# H3 contribution contract v1

H3 owns request validation, branch encoding, scheduling, noise-mask writes,
composition and exact-delivery verification. Providers contribute inputs to
existing mechanisms. They cannot mutate arbitrary graphs, override ownership,
load packs, or discover the host installation from shared H3 modules.

The existing extension registry exposes `h3_av.provider` version 1. A pack puts
one YAML manifest per capability under `extensions/h3_av.provider/`. The point
is metadata-only (`effects: none`, no executable `entry`). Its JSON Schema is
`extensions/points/provider.schema.json`. Registry parsing checks structure
without importing provider code. The host supplies admitted manifests and pinned
provenance as `ProviderContribution` values to `shared/contributions.py`; H3
never imports Astrid. The host may resolve a declared pure `admit` reference and
supply its callable separately. A selected unresolved reference fails closed.
The test kit, rather than the schema, measures whether that callable is pure.

`assemble_snapshot` is the single admission authority for one job. It validates
all supplied metadata independently of registry scope shadowing, rejects duplicate
qualified IDs and kinds, checks API versions, and freezes nested mappings and
sequences. Built-in rows come directly from `generation.LIMITS`; there is no
second capability table. The snapshot includes discovery rows, provider identity,
selected contributions, job facts, used requirements, cost, and a canonical SHA256
digest. `as_dict()` returns a detached JSON value, never mutable snapshot storage.
Describe, admission, dry run and compilation must carry this same snapshot;
constructing another snapshot at a later boundary is not permitted.

Sockets have fixed wire signatures:

| Socket | Input → output | Cardinality |
| --- | --- | --- |
| actions | graph → media, curve or data | stack |
| conditioning | CONDITIONING → CONDITIONING | stack |
| model | MODEL → MODEL at a published anchor | ordered chain |
| guider | MODEL, CONDITIONING[] → GUIDER | one per pass |
| sampler_wrap | SAMPLER → SAMPLER | stack |
| loop | GUIDER, SAMPLER, LATENT, SIGMAS, NOISE → LATENT | one per pass |
| media | IMAGE, AUDIO or LATENT → same type | stack; execution reserved for Plan 107 |

A contribution can fill several sockets. `ports` names wire types, `nodes` pins
repository commits and classes, and `parameters_schema` validates selected job
parameters. `clocks` names clip time, frame range, mask time (`frames` or
`latent`), audio time, denoising progress, block depth, reference-media time or
out-of-canvas position, with kept-span and unsampled-span policies. Clock
conversion and socket execution belong to subsequent assembly cards. Metadata
admission does not imply that a new socket is executable or live-tested.

Every row and contribution declares a footprint. Writes use ComfyUI surface names:
`wrapper:<TYPE>/<key>`, `object_patch:<path>`, `patch_replace:<key>`,
`weights:<key>`, `denoise_mask_fn` or `forward_hook:<module>`. Modes are
`exclusive`, `single`, `additive` and `chain`; two overlapping writes require the
same stacking mode, and exclusive or single writes never stack. Scope is `global`
or an explicit branch identity. Global writes overlap every branch. Guider and
loop remain exclusive even if they declare no patch writes. Admission preserves
stable qualified-ID order for stacks; providers must not depend on discovery order.

Footprints also declare requirements, refused features or contributions,
runtime hooks, self-clocking and provided node classes. Dependencies must be
selected; declared requirements must be available. Selection never silently
activates a dependency. Native node requirements retain their existing conditional
rows and enter the job requirement union only when the host's arrangement analysis
reports that condition. Unselected providers contribute no nodes, requirements or
cost. Discovery requirements are not a claim that a graph uses them.

Module or class patches, writes outside managed scratch, HTTP dependencies,
environment or user-folder reads, and provider noise-mask writes are prohibited.
The schema refuses declarations of them; the test kit measures hidden behavior.
A passing metadata admission is not a verified combination receipt. Combinations
remain `untested` until test-kit receipts justify `verified`.

Cost is declared as evaluations per denoising step: a nonnegative scalar or one
value per job step. Contributions' values are summed at each step. A used capability
row can declare `footprint.cost_limit` in the same form. Admission permits equality
and refuses an excess, naming the contributions and limiting row. Rows without a
limit impose none; no global ceiling or required budget is invented. Decision 65
leaves the real ceiling and this aggregation policy open to RS1b/Lead review.

Action references name admitted ordinary pack-owned preprocessing actions, never
fake lever kinds or another lowering mechanism. Their output enters normal request
bindings. Dangling and unadmitted references fail even during discovery. Data
points carry a pinned asset SHA256 and licence; intent metadata, an intent-named
template and a hand-written skill section are required. Describe may index those
sections but must never generate the editorial skill.

Decision 69 reserves `weights:*` as **declared conservative, key unknown at
admission** for native adapters. It is not an actual Patcher key. It overlaps
every measured `weights:<key>` in either direction and uses the normal mode and
scope compatibility rules. Today's single native adapter remains admitted.
Open CC-14 follow-up: replace this wildcard with measured keys per model when
the pack test kit can supply them. Until then, no invented tensor key is used.

Provider identity must match the qualified ID's pack component. Versions remain
strings, as emitted by the existing registry; no new semantic-version restriction
is imposed. Manifest identities accept the registry's 12 hexadecimal SHA256 prefix
or the full 64 hexadecimal SHA256. The host remains responsible for supplying
admitted provenance: H3 cannot authenticate source bytes from a digest string
alone. `live-tested` capability rows require a run reference and calendar date,
using the same `run_reference` and `date` fields as native rows.
