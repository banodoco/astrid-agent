# Where generation runs

Linux supports local generation through VibeComfy: run your own ComfyUI and
pass `comfy_url` to `vibecomfy.run`. H3 (`h3_av`) currently performs inference
only on RunPod workers. A locally running controller does not imply local
model execution.

**Managed setup** means Astrid supplies an engine environment or prepares a
worker. **Bring your own** means you supply the running engine, admitted
interpreter/session, or provider account. **Unsupported** refers to the named
execution route, not the operating system’s ability to run Astrid’s client.
Cloud API clients can run locally on all three OSes while inference stays
with their provider; running such a client on RunPod does not move inference
to RunPod.

The table records code routes, not hardware qualification. In particular,
Windows NVIDIA environments are candidates, and a bring-your-own native
session still requires a compatible engine/device. No macOS CUDA support is
implied. Each cell cites the setup, dispatch or provider code that defines it.
The scope is model generation and its wrappers, rather than media processing,
renderers (for example Blender), or LoRA training. Four packs that moved to
`poms_packs` — `fal`, `foley`, `seedance_local` and `discord_local` — are
installed with `astrid packs add <pack>` and documented in that repository, so
the table has no rows for them.
[astrid-beta-capabilities.json:290](../../config/astrid-beta-capabilities.json#L290)
[astrid-beta-capabilities.json:320](../../config/astrid-beta-capabilities.json#L320)
[astrid-beta-capabilities.json:1506](../../config/astrid-beta-capabilities.json#L1506)
[astrid-beta-capabilities.json:1541](../../config/astrid-beta-capabilities.json#L1541)

| Pack / route | Windows locally | Linux locally | macOS locally | RunPod |
| --- | --- | --- | --- | --- |
| `vibecomfy` [pack.yaml:2](../../astrid/packs/vibecomfy/pack.yaml#L2) — existing ComfyUI (`comfy_url`) | Bring your own running ComfyUI. [run.py:510](../../astrid/packs/vibecomfy/actions/run/run.py#L510) | Bring your own running ComfyUI; no managed installation. [run.py:510](../../astrid/packs/vibecomfy/actions/run/run.py#L510) [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) | Bring your own running ComfyUI; no managed installation. [run.py:510](../../astrid/packs/vibecomfy/actions/run/run.py#L510) [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) | Bring your own ComfyUI on the executor host; URL must be loopback. [vibecomfy_local_server.py:14](../../astrid/core/generation/backends/vibecomfy_local_server.py#L14) |
| `vibecomfy` [pack.yaml:2](../../astrid/packs/vibecomfy/pack.yaml#L2) — managed/runtime route | Managed Windows NVIDIA candidate environment (not device-qualified). [gpu_environment.py:181](../../astrid/core/generation/gpu_environment.py#L181) | No managed setup in this planner; use the bring-your-own URL route above. [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) [run.py:510](../../astrid/packs/vibecomfy/actions/run/run.py#L510) | No managed setup in this planner; use the bring-your-own URL route above. [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) [run.py:510](../../astrid/packs/vibecomfy/actions/run/run.py#L510) | RunPod machine route: `generate video --entry h3 --placement runpod` ships the built graph to the rented machine. [machine_run.py:26](../../astrid/core/execution/machine_run.py#L26) [comfyui_engine.py:284](../../astrid/packs/vibecomfy/extensions/generation.engine/comfyui_engine.py#L284) |
| `wan2gp` [pack.yaml:2](../../astrid/packs/wan2gp/pack.yaml#L2) — native session | Managed Windows NVIDIA candidate environment; host must admit the native session. [gpu_environment.py:181](../../astrid/core/generation/gpu_environment.py#L181) [driver.py:10](../../astrid/packs/wan2gp/src/driver.py#L10) | Bring your own admitted checkout/interpreter; no managed environment. Engine/device compatibility is required. [driver.py:10](../../astrid/packs/wan2gp/src/driver.py#L10) [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) | Bring your own admitted checkout/interpreter; no managed environment. Engine/device compatibility is required. [driver.py:10](../../astrid/packs/wan2gp/src/driver.py#L10) [gpu_environment.py:134](../../astrid/core/generation/gpu_environment.py#L134) | Bring your own admitted host session; this pack has no RunPod setup action. [driver.py:10](../../astrid/packs/wan2gp/src/driver.py#L10) [pack.yaml:151](../../astrid/packs/wan2gp/pack.yaml#L151) |
| `h3_av` [pack.yaml:2](../../astrid/packs/h3_av/pack.yaml#L2) — H3 inference (the `h3` entry of `astrid generate`) | Runs on the selected target: local, attached ComfyUI or a managed install. [placement.py:7](../../astrid/core/generation/placement.py#L7) | Same. [placement.py:7](../../astrid/core/generation/placement.py#L7) | Same. [placement.py:7](../../astrid/core/generation/placement.py#L7) | RunPod machine: build runs on the controller and again on the machine; the graph and `after_outputs` run on the machine. [hooks.py:5](../../astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py#L5) [comfyui_engine.py:284](../../astrid/packs/vibecomfy/extensions/generation.engine/comfyui_engine.py#L284) [comfyui_engine.py:307](../../astrid/packs/vibecomfy/extensions/generation.engine/comfyui_engine.py#L307) |
| `generation` [pack.yaml:2](../../astrid/packs/generation/pack.yaml#L2) — local image/video/audio backend | Bring your own admitted VibeComfy runtime; managed NVIDIA environment planning is available. [vibecomfy.py:59](../../astrid/core/generation/backends/vibecomfy.py#L59) [gpu_environment.py:181](../../astrid/core/generation/gpu_environment.py#L181) | Bring your own VibeComfy runtime; this facade selects embedded/checkout profiles, not the direct URL route. [vibecomfy.py:59](../../astrid/core/generation/backends/vibecomfy.py#L59) | Bring your own VibeComfy runtime; this facade selects embedded/checkout profiles, not the direct URL route. [vibecomfy.py:59](../../astrid/core/generation/backends/vibecomfy.py#L59) | Bring your own worker runtime; backend selection remains VibeComfy. [vibecomfy.py:59](../../astrid/core/generation/backends/vibecomfy.py#L59) |
| `generation` [pack.yaml:2](../../astrid/packs/generation/pack.yaml#L2) — cloud fal backend | Bring your own fal credential; inference is on fal. [pack.yaml:20](../../astrid/packs/generation/pack.yaml#L20) | Bring your own fal credential; inference is on fal. [pack.yaml:20](../../astrid/packs/generation/pack.yaml#L20) | Bring your own fal credential; inference is on fal. [pack.yaml:20](../../astrid/packs/generation/pack.yaml#L20) | Unsupported as RunPod inference: this route submits to fal. [pack.yaml:20](../../astrid/packs/generation/pack.yaml#L20) |
| `generation` [pack.yaml:2](../../astrid/packs/generation/pack.yaml#L2) — OpenAI image route | Bring your own OpenAI credential; inference is on OpenAI. [pack.yaml:1068](../../astrid/packs/generation/pack.yaml#L1068) | Bring your own OpenAI credential; inference is on OpenAI. [pack.yaml:1068](../../astrid/packs/generation/pack.yaml#L1068) | Bring your own OpenAI credential; inference is on OpenAI. [pack.yaml:1068](../../astrid/packs/generation/pack.yaml#L1068) | Unsupported as RunPod inference: this route calls OpenAI. [pack.yaml:1068](../../astrid/packs/generation/pack.yaml#L1068) |
| `generation` [pack.yaml:2](../../astrid/packs/generation/pack.yaml#L2) — speech (`edge-tts`) | Bring your own `edge-tts` dependency; synthesis uses Microsoft’s service. [pack.yaml:1571](../../astrid/packs/generation/pack.yaml#L1571) | Bring your own `edge-tts` dependency; synthesis uses Microsoft’s service. [pack.yaml:1571](../../astrid/packs/generation/pack.yaml#L1571) | Bring your own `edge-tts` dependency; synthesis uses Microsoft’s service. [pack.yaml:1571](../../astrid/packs/generation/pack.yaml#L1571) | Unsupported as RunPod inference: synthesis uses Microsoft’s service. [pack.yaml:1571](../../astrid/packs/generation/pack.yaml#L1571) |

## Connect your own ComfyUI

Find running local servers with this read-only discovery helper:

```sh
python3 -m astrid.packs.vibecomfy.local scan
```

Pass the discovered loopback URL as `comfy_url` to `vibecomfy.run`. Astrid
attaches to that ComfyUI; it does not install, start or restart it. See the
[VibeComfy connection flow](../../astrid/packs/vibecomfy/docs/SKILL.md#run-on-your-own-comfyui).
This direct URL route is distinct from the embedded/checkout runtimes used
by the `generation` facade.

## Select H3 execution deliberately

`h3` is an entry of the one generate path: `astrid generate video --entry h3 --request R --asset-map M`.
Its build (prepare and compile, CPU, deterministic) runs where the command runs, and again on the
rented machine for a RunPod job. The graph runs on the selected target (local, attached or a RunPod
machine), and `after_outputs` composes and verifies the candidate on the machine that ran the graph,
before the output is sealed. `--no-wait` is refused for h3, because the build state lives only for the call.

The fal pack’s MiniMax H3 endpoint is a separate provider route; it does not
make `h3_av` available for local inference.
