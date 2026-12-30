# One authoring path, many extension points

An author imports a workflow or builds one in Python, changes it and validates
it with the generator's own tools. Publishing that recipe in Astrid adds a
declaration: one YAML file under `<pack>/extensions/<point>/`. Nothing else is
required until a demonstrated need appears.

This guide is the installed, human-readable half of the [extension point
contract](contract.md). The other half is the machine-readable contract every
point owner publishes, which you read with `inspect --point`.

## Start here

| I want to... | First move | Stop when... |
| --- | --- | --- |
| Change an existing graph | Import the graph once, or load a bundle. Fork a generated template with `copy-to-recipe` for direct edits. Inspect ports before editing. | A setter or exposed input changes the value. Preserve original bytes and record the edit. |
| Build something new | Use `new_workflow` with typed nodes and named inputs and outputs. A recipe's `build()` returns a workflow object. | The recipe validates in the generator alone. Use documented raw calls for verified nodes without wrappers. |
| Reuse part of a graph | Use a function or block returning handles for new connections. Use a patch for repeatable edits that preserve the interface. | Other recipes can call it directly. Add a custom executable node only if graph operations cannot express the computation. |
| Expose it in Astrid | Contribute a ready template under the workflow point with bindings, defaults and a pack dependency. | A fixed graph needs no hook. An author importing the SDK also declares its tested Python range. |
| Change topology per job | Add a deterministic `build(inputs, files, out)` adapter that calls the recipe. Return the workflow, its bindings and a plan. | Only add assets, source requirements, transport or `after_outputs` for a demonstrated need. |
| Control an existing generator | Call its public entry. For a new control, contribute data at the generator's own point. | The caller can address it without owning the workflow or starting a job. |

Graph operations belong to the generator's own SDK. Read the [VibeComfy
authoring guide](https://github.com/banodoco/VibeComfy/blob/ebce92abb03a5f669ccbaf33cb96c39528bd800d/docs/authoring.md)
for node, block, patch and bundle mechanics; this guide covers the Astrid
declaration around them.

## Read a point's contract

Every point owner publishes its contract as data. Read it before you write
anything:

```bash
python3 -m astrid.core.pack.cli inspect <owner_pack> --point <owner_pack>.<point>
```

Add `--json` for the machine-readable form. The contract names:

| Field | Meaning |
| --- | --- |
| `purpose` | What the point is for, in one sentence. |
| `compatibility` | The API range your `api:` value must fall inside (`min_supported`..`version`). |
| `effects` | The declared effects the point admits: `none`, `read` or `edit`, plus any allowed `io`. A contribution may not claim more than the point allows. |
| `fields` | The JSON Schema your contribution's own fields must match. Unknown fields are rejected. |
| `limits` | `cardinality: one` means at most one contribution is active; `many` means the host picks or merges. |
| `example` | A worked invocation, taken from the point or from one admitted contribution. |
| `template` | A ready starter contribution, when the point ships one. |
| `harness` | The point owner's own host-specific check. It runs only when you ask for validation, never while the contract is read. |
| `commands` | The exact `inspect`, `validate` and `scaffold` commands for this point. |

Reading a contract is static: Astrid parses manifests and imports no
contribution code. Only `validate` runs the owner's `harness`.

## Scaffold, then validate

```bash
python3 -m astrid.core.pack.cli new my_pack --point <owner_pack>.<point>
cd my_pack
python3 -m astrid.core.pack.cli validate . --point <owner_pack>.<point>
```

`new --point` writes `extensions/<point>/<key>.yaml` and adds the point owner
to `dependencies.packs` when the point belongs to another pack. It refuses an
unknown point, an invalid key and a starter that does not validate.

`validate --point` scopes the report to one point and its contributions. Every
refusal names the reason and one fix, for example:

```text
my_pack.palette.yaml: api: targets colorpack.palette api 7; this Astrid supports 1..2
fix: set api to a supported version (1..2)
```

## When a template alone suffices

A point that declares a `template` ships a complete starter contribution.
Copying it is the whole job: no hook, no build adapter, no second graph.

- **Use the template alone** when the contribution is data — a fixed graph, a
  palette, a provider selection, a set of defaults. The template is the
  contribution; `new --point` copies it, and `validate` proves it.
- **Add a hook** only when the host must compute something per job: a
  deterministic `build(inputs, files, out)`, an `after_outputs` step, or an
  entry that resolves inputs. Declare the hook in the contribution manifest and
  keep it pure and deterministic, because it may run more than once.
- **Add a dependency** only when you import another pack's public entry. A
  contribution to another pack's point always needs that direct
  `dependencies.packs` edge; the validator refuses it otherwise.

## Worked example: a colour pack

This example is deliberately non-video and independent of any generator. It
publishes one data-only point and two contributions to it.

`colorpack/extensions/points/palette.yaml`:

```yaml
description: A named palette a host renders beside its own output.
version: 2
min_supported: 1
side: client
cardinality: many
effects_allowed: [none, read]
protocol: data
schema: palette.schema.json
template: ../../templates/palette.yaml
```

`colorpack/extensions/colorpack.palette/caption_palette.yaml`:

```yaml
api: 2
summary: A caption palette that keeps captions legible on any background.
example: colorpack.palette caption_palette
effects: none
colors: ["#101010", "#f5f5f5"]
label: caption
```

Read the contract, scaffold a second contribution, and validate:

```bash
python3 -m astrid.core.pack.cli inspect colorpack --point colorpack.palette
python3 -m astrid.core.pack.cli new swatchpal --point colorpack.palette --key palette
python3 -m astrid.core.pack.cli validate ./swatchpal --point colorpack.palette
```

`tests/core/pack/test_point_help.py` pins this fixture byte for byte and proves
that reading the contract, scaffolding from it and validating it import no
contributor code.

## At integration: inputs, staging and the finish helper

The colour example stops at data. When a contribution runs inside a job, three
things come from the host rather than from your pack, and the installed
[author test](https://github.com/banodoco/astrid-dev/blob/d8ed164fc4f081a9d8a3041c22e70184e6a68579/plans/141-steerable-motion-extraction/evidence/workflow-authoring.md#ex-11--author-test-before-switching)
(EX-11) is the worked path for all three:

1. **Input resolution.** The host resolves declared inputs, seeds and files
   before your hook runs. Resolve a missing seed once per attempt, before final
   binding, and never re-resolve inside the hook.
2. **Managed staging.** The host writes the job's assets once and stages them
   for the worker. Bind two ports to the same file rather than writing it twice,
   and let the host's archive writer own the payload and its lineage.
3. **The public finish helper.** Return the output and its evidence through the
   one public constructor at the engine's finish boundary. Do not subclass the
   result, attach custom attributes or import host internals; the host checks
   the declared evidence limits, output count and role, and seals the evidence
   against the final replacement bytes.

The [shared capabilities
review](https://github.com/banodoco/astrid-dev/blob/d8ed164fc4f081a9d8a3041c22e70184e6a68579/plans/141-steerable-motion-extraction/evidence/shared-capabilities.md)
records why those three are shared and what each caller must preserve.

## Related

- [The pack contract](contract.md) — what a pack declares and how it is admitted.
- [Creating Astrid packs](creating-packs.md) — the full manifest reference.
- [The vibecomfy.workflows point](workflows-point.md) — the video/graph point in detail.
- [When and how to create a pack](../guides/create-a-pack.md) — the authoring entry point.
