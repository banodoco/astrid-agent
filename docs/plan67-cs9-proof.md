# Plan 67 / CS-9 independent proof and join blockers

Author: `h3-p67-u13-author`, to `h3-p67-manager`, board
[astrid-dev #2090](https://github.com/banodoco/astrid-dev/issues/2090).

**Disposition: independent candidate; final CS-9 provider/worker proof is blocked.**
This candidate adds two ordinary toolkit fixtures and focused tests. It changes
no production code, existing assertions, pins, installer scripts, or CS-11
source receipts. It adds no framework, shipped NKD action, executable lowering,
automatic node/model installation, PR, merge, or additional review round.

## Source and authority

- Agent base: `a6f77f8357a19c8193531f4cfa2940ba1984e427`, tree
  `01730302bae83f1775ce63ec53b79d040ee8d709`; branch `task/67/67-U13`.
- [CS-9 card and 67-U13 execution unit](https://github.com/banodoco/astrid-dev/blob/main/plans/67-h3-community-steering/tasks.md),
  [H3 brief](https://github.com/banodoco/astrid-dev/blob/main/releases/16/briefs/h3.md),
  [continue-work ruling #7318854539](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7318854539).
- Initial path reservations:
  [#7320071961](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7320071961).
  Missing P1 join reported before any production edit:
  [#7320119286](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7320119286).
- Local environment built with `scripts/worker-env/agent-setup.sh`: Python
  `3.13.5`; Runtime `6edc705decbd5218ac9bb4278d7655e6e7f67537`;
  VibeComfy `3ec908513a6c953c57d3e068c05248bc74f3e56f`;
  lifecycle `9f88ef7640bc664f697112d966ecefa123d44340`.

The final exact candidate SHA and hosted run belong in the signed board
handoff. The commit's `Proof:` trailer selects the two new test modules below.

## Carried CS-11 evidence

[CS-11 close #7319310417](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7319310417)
records exact-head hosted run
[46673052525](https://github.com/banodoco/astrid-agent/actions/runs/46673052525),
177 passed. [Installed receipts #7316215862](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7316215862)
record the unmodified installed-interpreter Linux fresh witness, 8/8, and
genuine R15 update witness, 9/9. Their receipt hash prefixes are
`843b6834c371c264` and `26b65a67d84d352a` respectively.
[Handoff #7313478656](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7313478656)
contains the source/manifest identities and staging instructions.

Those receipts are carried, not rerun or expanded here. The exact upstream
NKD bytes remain the five files in `tests/fixtures/h3_nkd_package`:

| Identity | Value |
| --- | --- |
| Repository / subpath | `banodoco/poms_packs` / `h3_nkd_steering` |
| Source commit | `601ae1a2ea19079191c410085f6b4fa1af403a9e` |
| Source tree | `f2d4ae8bc07db77b8df04bfded193f133f91e917` |
| pack-tree-v1 | `faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52` |
| External NKD node pin | `c157722a2b484d80dee6b6d3f166c90d9ec197b8` |

The upstream fixture declares no action, executable entry, lowering, or owned
preset point. No code or point is added to it. Windows/macOS installed proof,
P31's real release manifest, and the real-workspace pre-apply migration remain
outside these receipts; the close assigns the latter to the Qualifier.

## Independent implementation

`tests/fixtures/h3_toolkits` contains exactly two new pack roots:
`h3_toolkit_story` and `h3_toolkit_finish`. Both declare direct dependencies on
`h3_av` and `h3_nkd_steering`. Their H3 contributions contain native recipe
metadata, no executable code, and no extra node/model requirements.

The tests reuse the existing local Git `Repository` helper, install the exact
NKD bytes through `install_release_manifest`, then install only the two
toolkit IDs from a separate local Git source through `install_group`. This
proves real transaction and registry behavior against exact source bytes. The
local transport commit is truthfully different from the upstream poms commit;
it is not a new installed-release receipt or a claim that the ephemeral
fixture repository is published.

The install/discovery module proves:

- One installed NKD identity shared by both toolkits; no NKD reinstallation,
  PIN/admission/definitions mutation, or code import during metadata discovery.
- Coherent real collection/discovery, exact source/digest bindings, and consent
  and prepared receipts from the existing transaction owner.
- Removing either independent toolkit retains NKD and the other toolkit.
  Removing NKD with a consumer still installed refuses before consent and
  preserves every collection byte. Removing both leaves NKD intact.
- Repeating an unchanged install publishes no new generation. Updating only
  one toolkit preserves the other and NKD; rollback restores its exact prior
  PIN, source and admission.
- Invalid provider API, missing direct point-owner dependency, unknown point,
  malformed node pin, mismatched source digest, and missing NKD refuse without
  publishing or fetching an undeclared package.
- The real project disable configuration filters one contribution while the
  other toolkit and NKD remain available; re-enable restores it.

A second topology uses the **same two toolkit packs**. Story owns a tiny
versioned, schema-checked data point. The finish pack gains a direct dependency
on story and a `quiet` contribution to that point, distinct from its H3
`recipe` key. The test resolves and consumes the prompt preset in the ordinary
native H3 recipe compiler. It also checks hard-owner removal and incompatible
point upgrades refuse. This is an arbitrary ordinary owner-chain witness; it
does not stand in for the missing NKD-owned point or curve-action consumption.

The native recipe/worker module proves:

- Native generation and masked-edit graph equality before installing, while
  installed, and after removing NKD/toolkits, through `entries.build_entry`.
- Identical used node/model requirements and no NKD node demand for either
  native recipe. Snapshot digests and requirements agree across preparation,
  compilation and the resolved job view.
- The actual report distinguishes reference-slot conditioning of generated
  content from protected source audio; the masked edit protects samples
  `[0, 48000)`. A fixture-owned prompt preset reaches the compiled graph.
- The existing real serialized worker path (`local_job.run_job`) reconstructs,
  composes, verifies and materializes output with the toolkit collection
  installed. It preserves all assertions in the existing worker control.
  Only engine readiness/preparation and sampling are faked. Seed and attempt
  substitutions refuse before preparation/sampling.

These are native worker controls with unused external metadata present. They
are not installed-provider projection, external lowering or provider worker
custody proof. No provider inputs or active-source records are injected to
make those claims appear to pass.

## Runtime-observed missing join

A separate CPU diagnostic used the same fixture installers, then called real
`ExtensionRegistry().load()`, `comfyui_facts()` / `host_provider_inputs()`, and
`runpod.machine.build_selection("h3", staging)` without a `sources` override.
No machine was claimed and no legacy source-state file was seeded.

Observed 2026-12-01 at 18:04:09 UTC on the exact base plus the new fixtures:

| Boundary | Observed value |
| --- | --- |
| Published group | `h3_nkd_steering`, `h3_toolkit_finish`, `h3_toolkit_story` |
| Effective H3 registry | `h3_nkd_steering.nkd`, `h3_toolkit_finish.recipe`, `h3_toolkit_story.recipe` |
| Registry versions / sidecar digests | `0.1.0 / a84811656ea9`, `1.0.0 / a806e1499c32`, `1.0.0 / 111f1864c946` |
| Production host provider inputs | Empty; `EngineFacts` has no `extension_facts` |
| Real worker selection | `{"schema":"astrid.machine-selection.v1","entry":"h3","packs":[],"entries":[]}` |
| Installed IDs missing from worker selection | All three |
| `unshipped_entry_reason("h3")` | `None` |

The [complete captured diagnostic](../tests/fixtures/h3_toolkits/receipts/worker-selection-a6f77f83.json)
is retained with the fixtures. Diagnostic receipt SHA256:
`1390b9acd90b6151decce1067883b7f14fd6b619d1ed1ae2801ae0e5d8290a90`.
Fixture helper SHA256:
`2e099a071745c5f6f508cb50049052285b3924ba12bb926f26e02aa35763cc49`.
The diagnostic's local NKD transport commit was
`cdaa5292ef559d3d813b5c5e8915159a3479e18c`; its local toolkit transport commit was
`fd7dc01c9f43003b6c2b30555ab195821dcd7157`. Those commits identify the ephemeral
fixture sources, separately from the preserved upstream identity above.

| Installed package | pack-tree-v1 | Definitions SHA256 |
| --- | --- | --- |
| `h3_nkd_steering` | `faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52` | `ab46c45ebe6815e28f824ff931d4de905f996f6ea46d77aad8014a063aff09cc` |
| `h3_toolkit_finish` | `acdda87920cd0f0bd5d700c3dc85f01014063f691254285d6fc11f8cdbbb2309` | `4314489cf8c274ed7213be01098c0623d9b33ec4fcd9a74b274369eca61ae093` |
| `h3_toolkit_story` | `02b5a3fb3b6caaac34e438fb878618bfb074a3fcbc92793f1ca44102afb13412` | `974bcb5ede938d4ccd5027946d208426be30f059ba66c78a6384cd2b9f077038` |

The group revision was 2, transaction `1f8b9c7002c64bda890e6c4f7733c3f4`.
NKD retained its revision-1 admission, transaction
`b70f8ffc0c164b2c916b165bc5df5c68`. The selection archive SHA256 was
`dd84440ee0b7cbb07f449ee2195f7af8c74d0ae1f89ceda1cfd1afd6497519bf`.

Replay the boundary with the built local test environment; this command prints
a diagnostic and does not assert that absent joins are acceptable behavior:

```bash
PYTHONPATH="$PWD.env/vibecomfy" "$PWD.env/venv/bin/python" - <<'PY'
import json
import tempfile
from pathlib import Path
import pytest
from tests.packs.h3_av import test_composed_toolkits as f
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.transaction import read_group
from astrid.packs.h3_av.shared.contributions import host_provider_inputs
from astrid.packs.runpod.machine import build_selection, unshipped_entry_reason

with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as mp:
    root = Path(directory)
    case = f._case(root, mp)
    f._install(case)
    group = read_group(case.root)
    registry = ExtensionRegistry().load()
    inputs = host_provider_inputs(comfyui_facts())
    _, selection = build_selection("h3", root / "worker-stage")
    print(json.dumps({
        "installed": sorted(group.paths),
        "registry": [c.id for c in registry.contributions(f.POINT)],
        "host": [c.id for c in inputs.contributions],
        "selection": selection,
        "entry_refusal": unshipped_entry_reason("h3"),
    }, indent=2))
PY
```

## Remaining claims and recommendation

| Missing input | Claim still blocked | Existing owner / evidence |
| --- | --- | --- |
| 116-P1 B | Actual installed-provider projection into H3 discovery/build | [#7298109295](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7298109295), [#7319116853](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7319116853) |
| 116-P1 C | Exact group-installed provider shipping/custody and provider-level pre-claim refusal on local/attached/RunPod paths | Same protected P1 ownership; runtime diagnostic above |
| Joined Plan 66 executable typed seam | Actual fixture lowering through existing sockets, used-node/model reconciliation, duplicate-kind/conflict and stale/untrusted/unshipped-provider execution refusals | Current point is `protocol: data`; this base's compiler invokes native lowering only; CC-14 join remains external |
| CS-3 / 67-U5 | Phased guide scheduling in the final composition | Pending Plan 68 CC-4 input |
| CS-4 / 67-U7 | Real NKD curve action and consumption of a toolkit preset at an NKD-owned point | Current exact NKD source has no action or owned point |
| CS-8 / 67-U11 and Plan 70 recipe | Programme and continuation recipe integration, final exact/soft report | Not landed in the assigned base |

Recommendation: keep this independent candidate on its sole task branch; the
manager/orchestrator joins accepted exact prerequisites in the prescribed
order, then resumes CS-9 on the resulting authorized base for external
activation/lowering/custody and real curve/preset consumption. Do not copy or
replace P1/RS1 production functions from this task. Plan 67 R remains the one
final review round; this work commissions no review.

## Focused proof

The two existing baseline controls passed on the pinned base (2 passed):

```text
tests/core/generation/test_build_commitment_worker.py::test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission[none]
tests/packs/h3_av/test_provider_snapshot_integration.py::test_provider_absence_leaves_native_graph_and_requirements_unchanged
```

Candidate selectors, also the final commit's exact `Proof:` trailer:

```text
tests/packs/h3_av/test_composed_toolkits.py
tests/packs/h3_av/test_composed_toolkit_workers.py
```

Run locally with `bash scripts/worker-env/agent-pytest.sh <selectors> -q -rA`.
The first module contains 13 cases and the second 6. Initial new-harness
failures checked the consumer ID in the human error string instead of
`compatibility.pack_id`, and looked for the literal word `soft` in a report
that exposes conditioning/ownership fields. The final harness checks those
real structured fields, preserves full graph equality and all existing worker
assertions, and changes no pre-existing test or production behavior. The final
exact counts and hosted run are recorded in the board handoff.

Adjacent edits: none. Existing CS-11 receipts and source files: unchanged.
