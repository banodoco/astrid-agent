# The `vibecomfy.workflows` point

A pack contributes a workflow family with one YAML file in
`<pack>/extensions/vibecomfy.workflows/<key>.yaml`. The point is declared in
`astrid/packs/vibecomfy/extensions/points/workflows.yaml` (version 1, side `agent`,
cardinality many, effects `none`).

| field | required | meaning |
| --- | --- | --- |
| `ready_root` | yes | Folder of ready templates, relative to the manifest, kept inside the pack. Registered with `plugin_api().register_ready_root()` for each contribution. |
| `entries` | no | Thin entries in VibeComfy's shape `{id, kind, modes, bundle, needs, binds, defaults}`. Plugin templates are absent from the static template index, so the entry is declared here. |
| `inputs` | no | The entry's own interface: `[{name, type, required, description}]`, `type` one of `string integer number boolean file file_map json object array`. When present they replace the bundle's widgets in `describe`. Astrid's field, stripped from the thin entry VibeComfy sees. |
| `default_mode` | no | The mode used when the caller names none and the graph does not depend on it (h3's `build` picks the graph from the request). |
| `build` | no | `file.py:fn`. `build(inputs, files, out) -> {workflow, bindings, plan}`. Runs on the machine, on CPU, deterministically. `requirements()` reads the built graph's rows; the dry run calls it and prints `plan`. |
| `after_outputs` | no | `file.py:fn`. `after_outputs(job_dir, inputs, files, outputs) -> outputs`. Runs on the same machine after execute and before copy-back. If it raises, the job fails. It must not re-run prepare or compile: it reads what `build` left in the shared job directory. |

**`after_outputs` is not VibeComfy's template finalize** (`templates.py:1381`). That one runs while a
template is being assembled; this one runs once per job, after the engine has produced files.

**`build` must be pure and deterministic.** It runs on the controller, through `requirements()`,
before any machine exists, and may run more than once per job (`requirements()`, the dry run, then
the run). The same inputs and files must give the same graph, bindings and plan, with no network,
clock or random input. `build` and `after_outputs` share one directory: the job's `job_dir`, else its
`out`.

A hook that declares an `engine` keyword parameter receives the engine's facts
(`astrid.core.generation.engine_facts.EngineFacts`: pinned ComfyUI commit, model lock, asset
manifest, atomic JSON write, source checks). That is how a contribution stays free of Astrid
imports; h3_av's AST test (`tests/packs/h3_av/test_no_astrid_imports.py`) pins it. `build` may
also return `assets` (`{binding: path}`, the media the graph binds) and `bundle` (the folder of
the chosen graph) beside `workflow`, `bindings` and `plan`.

`needs` is a list of objects, as VibeComfy's strict entry validator requires
(`vibecomfy/entries.py`: exactly `id kind modes bundle needs binds defaults`).

Core never names `build` or `after_outputs`. `astrid.core.generation.workflows` reads the data and hands
the callables to the job; the comfyui engine's run site (`ComfyUIEngine.prepare`, `.finish`,
`.dry_run`) is the one place that calls them.

## File-map inputs

An entry input of type `file_map` is `{id: path}`. It ships in the managed-assets archive, one
binding per id named `<input>/<id>` (`asset_manifest.file_map_bindings`); `file_map_members`
reads the map back from a validated archive by input name.

## Node packs

No hook is needed for node packs: a template's own node pins win over the lock
(VibeComfy `custom_node_refs.py:241-247`).

## Grouped entries: one author entry, two native implementations

A tool can have more than one native implementation. The
`generation.grouped_entries` point (declared in
`astrid/packs/generation/extensions/points/grouped_entries.yaml`: version 1,
side `agent`, cardinality many, effects `none`, protocol `data`) lets an author
entry bind two or more explicit native implementations. It is data only: no
second compiler and no provider branch in the pack. A pack contributes it with
one YAML file in `<pack>/extensions/generation.grouped_entries/<key>.yaml`.

| field | required | meaning |
| --- | --- | --- |
| `entries[].id` | yes | The author entry's public id. |
| `entries[].kind` | yes | One of `image video audio`. |
| `entries[].modes` | yes | The modes the author entry serves, e.g. `[t2v]`. |
| `entries[].inputs` | no | The author entry's own interface: `[{name, type, required, description}]`, the same shape as the workflow point. |
| `entries[].implementations` | yes | Two or more `{id, entry, inputs}` bindings. |

Each implementation names a stable implementation `id`, a qualified `entry`
reference, and `inputs`: a mapping from the author entry's declared input names
to the target entry's declared input names. The `entry` is a workflow
contribution's id (the ComfyUI route) or a native pack entry such as Plan 12
W4's `wan2gp.generate_video`. The engine is derived from the resolved target,
never declared here.

`astrid.core.generation.entries.resolve_grouped_entry(entry_id)` resolves each
implementation to its target entry and refuses a repeated implementation id, a
target bound twice, a target that does not resolve, and a binding whose target
port type differs from the declared type. `entries.grouped_entries()` reads the
registry's validated data fields only: nothing is imported and no workflow graph
is loaded.

## One selection: list, describe, dry run and submission

A grouped entry is a tool. A request for it resolves to one tool, one owner and one
implementation, once, and that record travels with the request. `generate list`, `generate
describe`, the dry run and the submission all show the same record, and none of them looks the
tool up again by its short id.

**Naming a tool.** `--entry TOOL` (SDK: `entry="TOOL"`) selects the tool; `--entry
TOOL@IMPLEMENTATION` names one implementation and it must exist exactly. With no entry, the
slot's user pin selects the tool, then the highest-priority pack default (a `generation.defaults`
row naming the tool). That is the slot resolution every other entry uses, unchanged: an explicit
entry, then the user's pin, then the pack default. A tool id must not also name an ordinary
entry; the request refuses rather than guess which was meant.

**Owners.** The owner is the pack that declares the tool. Two enabled packs may offer one short
id. A slot pin names its owner (`astrid generate defaults set video t2v TOOL --pack PACK`) and the
owner is kept to the submission. With two owners and no pin the request is ambiguous and refuses,
listing `PACK/TOOL`. If the pinned owner is removed, the request refuses as stale: the other pack is
never substituted, and no default applies in its place. The same holds for ordinary entries
that two packs contribute under one id: both are kept, and an unqualified request for the id is
ambiguous.

**Choosing an implementation.** Only an implementation whose target entry is available
qualifies. With one, that is the selection. `--engine` narrows the choice to the implementations
on that engine, and conflicts with a named implementation that runs elsewhere. With several, and
no name or engine, the refusal lists them as `TOOL@IMPLEMENTATION` before anything is charged. A
named implementation that is not available is submitted as its own entry, so it is refused by the
same path as a direct request (for example `wan2gp.generate_video`, unqualified until Plan 34).

**The record.** `selection` carries `tool`, `pack`, `contribution`, `ref` (the manifest's
version and digest), `kind`, `implementation`, `entry`, `engine`, `mode`, `bindings`, `source`
(`explicit`, `user pin` or `pack default`), `chosen_by` and `digest`. The digest covers the
tool, owner, manifest revision, implementation, target entry, engine, mode and bindings, not
the source: the same outcome has the same digest however it was reached. `generate list` shows
it on each `grouped-entry` row, `describe` shows it with every implementation, a dry run
returns it under `entry.selection`, and the run keeps it in its generation intent metadata.

**Mutation after preview.** The dry run's digest can be handed back as the SDK control
`expect_selection`. A request whose selection now differs (a pin moved, a pack removed or a
manifest edited) refuses as `generation_selection_stale` before any provider is contacted.
`astrid generate video` passes the digest it resolved to the submission it makes, so one
command never previews one implementation and submits another.

**Inputs.** The values are the tool's own declared inputs. They are validated against the tool, then
renamed to the implementation's ports through its `inputs` bindings; the target entry validates them
again. An input the implementation does not bind is refused.

## Example transcript: one request settled on each implementation

`test_two_route_settlement` installs the PG17-3 pack
(`tests/fixtures/portable_generation/short_video`, tree
`1129ac16d77a030f6066d50ab1f7f48fc23714da`, unmodified) as an ordinary pack and settles
`prompt="a boat", seed=3, frames=17` once per implementation, then again with a failing job. Only
compute (the engines write bytes; no model, GPU or network) and external transport are doubled.
Admission, selection, input binding, availability, producer evidence checks, output typing and
upload and Runtime settlement run for real. This is simulated execution: no pixels are compared.

| | `short_video@comfyui` | `short_video@wan2gp` |
| --- | --- | --- |
| tool, owner | `short_video`, `short_video_pack` | `short_video`, `short_video_pack` |
| target entry, engine | `short_video_comfy`, `comfyui` | `wan2gp.generate_video`, `wan2gp` |
| selection digest | `sha256:4740e5af35c30a2a…` | `sha256:ee290017b55b2397…` |
| bindings | `prompt→prompt seed→seed frames→frames` | `prompt→prompt seed→seed frames→frames` |
| engine received | `workflow_inputs {"frames":17,"prompt":"a boat","seed":3}` | settings `prompt "a boat"`, `seed 3`, `video_length 17` |
| provider runs | 1 | 1 |
| registered video | `short_video.mp4`, `video/mp4`, port `vibecomfy_run`, ordinal 0, project `comfy` | `clip.mp4`, `video/mp4`, port `generated_videos`, ordinal 0, project `demo-project` |
| published digest = producer manifest digest, staging removed first | `sha256:04460d701c27b2a5…` | `sha256:a13a68e512b6fae7…` |
| failing job | `CapabilityInvocationError: producer failed`; nothing registered | `executor_failed` (`native Wan2GP job failed: native kernel panicked`); nothing registered |
| other implementation tried | never | never |

The ComfyUI request goes through `generate.video(entry="short_video@comfyui", …)`. The Wan2GP
request cannot: `generate.video(entry="short_video@wan2gp", …)` refuses with
`generation_route_unqualified` (the shipped declaration), and once that is declared qualified,
`GenerationFacade._resolve_public_entry` refuses every action-backed entry with
`CapabilityPreconditionError: action-backed generation requires a Runtime-admitted parent`. The
test therefore runs the Wan2GP job through `GenericPackHost.run_task` with the inputs the selection
normalised. Neither refusal falls back to the other implementation.

### Handoff

- **Identify Agent and pack.** `git rev-parse HEAD HEAD:tests/fixtures/portable_generation/short_video`
  gives the Agent commit and the pack tree for Plans 47, 25 and 34. The tree must equal
  `1129ac16d77a030f6066d50ab1f7f48fc23714da`.
- **Plan 34 (live output).** One gap stops a live run of this pack, and it is not covered by the doubles:
  1. `generate.video` cannot submit an action-backed entry (above), so a live Wan2GP request needs
     the Runtime-admitted submission path that Plan 34 owns, and the qualification of
     `wan2gp.generate_video`.
- **Accepted ComfyUI bundle shape.** A `vibecomfy.workflows` `bundle` is either a bare ComfyUI API
  graph (`{"<node_id>": {"class_type": …, "inputs": …}}`, the shape ComfyUI's `/prompt` accepts) or
  a `workflow.py` bundle. The pinned VibeComfy (`d9cdf4dd`) refuses a `{workflow_id, prompt}`
  wrapper as `Unsupported workflow shape: prompt_api`; this pack stores the bare API graph and the
  settlement loads it through `production_engine.load_workflow_path` with no test-side patch.
- **Plan 47 (install and rollback).** Nothing here proves installation; the test copies the pack
  into a clean pack root and discovers it.
- **Plan 25.** The selection record (`tool`, `pack`, `implementation`, `entry`, `engine`, `digest`,
  `bindings`) is the identity to compare; the digests above are deterministic for this pack.
- **Not claimed.** Independent review, hosted integration and producer replay.
