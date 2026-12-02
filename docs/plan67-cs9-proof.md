# Plan 67 / CS-9 projection proof and remaining integration claims

Author: `h3-p67-u13-author`, to `h3-p67-manager`, board
[astrid-dev #2090](https://github.com/banodoco/astrid-dev/issues/2090).

**Disposition: scoped installed-provider projection proved; final CS-9 is blocked.**
The current setup-repair continuation and expanded proof inventory are recorded
in [Accepted setup-only repair continuation](#accepted-setup-only-repair-continuation).
Earlier runs and findings below retain their original scope.
The original independent candidate adds two ordinary toolkit fixtures and
focused tests. The manager-authorized resume integrates exact accepted P1-B
merge `99117975b72835f4454691011cb3d5d06ed311cb` into this task branch and adds
projection proof. No U13-authored production change, assertion migration, pin
change, new framework, shipped NKD action, automatic node/model installation,
plan merge, PR, or additional review round is introduced.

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

Original candidate `79238336b8605573af5a4a9b0fb6972ac034bb3e` passed its 19
focused cases locally and in hosted run
[46711726119](https://github.com/banodoco/astrid-agent/actions/runs/46711726119).
The resumed candidate's exact SHA, tree, parents and hosted run belong in the
signed board handoff. Its contiguous `Proof:` trailer selects the inventory at
the end of this document.

## Accepted P1-B integration

[Manager acceptance #7328314033](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7328314033)
authorizes exact Agent merge `99117975b72835f4454691011cb3d5d06ed311cb`, tree
`a4ff59350ae86a32a3b05e438652c10d30c1284f`. Its exact merged-tree run
[46758042900](https://github.com/banodoco/astrid-agent/actions/runs/46758042900)
succeeded with 104 cases. The manager resumed this sole author in
[#7328359762](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7328359762).
Reservations precede edits in
[#7328460834](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7328460834)
and [#7328490627](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7328490627).

The verified live task head was the original candidate above. Live Plan 116
had advanced to `154c9cc236a24c019cb03ed5c489de4371579008`; the exact accepted
P1-B merge was verified as its ancestor. The task imports only `99117975`,
not the later selected-closure merge. Ordered parents of the task integration
are `79238336b8605573af5a4a9b0fb6972ac034bb3e` and
`99117975b72835f4454691011cb3d5d06ed311cb`; their common ancestor is
`55636b0176a6e7493e6a04d569d6db083ad69e4f`.
The published integration is commit
`e003998f138c977209b21e1befa363f971f926f7`, tree
`00afa72f36db01a14ebf287a93705233955b9be6`. The later authorized fixture
follow-up is an append-only child of that integration, not another merge.

The conflict-free automatic merge tree is
`4179b632a3d5a87c976c3b2f1f989a7ba95e61e9`. All 62 imported changed files are
byte-identical to the accepted incoming commit; no merged function body or
test assertion was hand-resolved. That input includes earlier Plan 66 work,
including typed lowering, and its already-authorized watermark identity
recapture ([Lead #7325576160](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7325576160));
Plan 116 R retains that recapture's review obligation.

The task's existing Runtime/VibeComfy/lifecycle pins, CS-11 installer witness,
NKD source receipt and fixture, default selection, frozen release group,
transaction validation ordering and legacy fixture setup all remain exact.
The automatic merge retained the original CS-9 tests and toolkit pack bytes
exactly. The bounded task-local fixture change described below preserves
every existing assertion and leaves the pack bytes unchanged. The existing
pinned environment above is reused; this does not create a new
installed-interpreter or platform qualification receipt.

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

On the original candidate, the native recipe/worker module proved:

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

Those original tests are native worker controls with unused external metadata
present. The additive module below now proves installed-provider projection;
selected external lowering and provider worker custody remain separate. No
provider inputs or active-source records are injected to make those claims
appear to pass.

## Historical runtime observation before P1-B

A separate CPU diagnostic used the same fixture installers, then called real
`ExtensionRegistry().load()`, `comfyui_facts()` / `host_provider_inputs()`, and
`runpod.machine.build_selection("h3", staging)` without a `sources` override.
No machine was claimed and no legacy source-state file was seeded.
This historical receipt is retained unchanged. The resumed observation below
supersedes only its empty-host finding.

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

## Resumed installed-group projection observation

The new module `tests/packs/h3_av/test_composed_toolkit_projection.py` uses the
same `_case` and `_install` helpers without modifying either. Six cases prove:

- Exact NKD and toolkit group admissions reach immutable paired
  `EngineFacts.extension_facts` and `extension_metadata`, then real
  `host_provider_inputs`, without provider-code import or injected facts.
- Public `describe_entry("h3", mode="i2v", intent=True)` exposes each of the
  three IDs once with its actual provenance, skill link and recipe templates.
  These unchanged packs have no actions or executable capabilities; public
  intent metadata is the appropriate observation, not an invented action.
- Real project disable/re-enable configuration updates both paired maps,
  the H3 adapter and public discovery without changing the installed group.
- Unadmitted source or definition bytes exclude only the damaged toolkit from
  fresh host facts. The prior immutable snapshot and the other toolkit/NKD
  identities remain intact; projection does not repair or mutate the group.
- The chained fixture's fourth contribution remains in generic host metadata
  under the story-owned preset point and is excluded from H3-provider inputs.
- An actual native recipe build carries all three installed provider
  identities into its sealed snapshot. Snapshot digests agree across the job,
  compilation and resolved view; unused external providers are not selected
  and add no NKD node requirement.

The [new captured diagnostic](../tests/fixtures/h3_toolkits/receipts/host-projection-p1b.json)
repeats the actual group, registry, host and worker-selection boundary. It
records both exact merge inputs and hashes of executed production/helper
files. It was captured before publication on the automatic merge plus the
additive test helper; it does not pretend the uncommitted observation already
had the final commit SHA.

| Boundary | Before P1-B | After exact accepted input |
| --- | --- | --- |
| Installed group | NKD and both toolkits | Same three package IDs and source digests |
| Effective H3 registry | Three contribution IDs | Same three contribution IDs |
| Production host provider inputs | Empty | `h3_nkd_steering.nkd`, `h3_toolkit_finish.recipe`, `h3_toolkit_story.recipe` |
| Public H3 intent discovery | Not claimed in original receipt | All three IDs, with real provenance/templates |
| Actual worker selection | Empty `packs` / `entries` | Still empty `packs` / `entries` |
| Entry-level shipping guard | `None` | Still `None` |

New receipt SHA256:
`2c4d1d6b2c8afa9ee247ceddfdbc18cfe137af1a031ad3d8dfabc91e928b4915`.
The installed collection and retained NKD admission were unchanged by this
observation. No legacy active-source state was created, no machine was
claimed, and no nodes/models were installed. `build_selection` was called
without a `sources` override. This demonstrates B projection and the still
missing C connection separately; it is not acceptance of empty worker
selection as correct provider execution behavior.

## Initial integration: retained worker assertion failure

The resumed local focused run completed **131 passed, 1 failed, 1 existing
warning in 377.77 seconds**. The sole failed ID is:

```text
tests/packs/h3_av/test_composed_toolkit_workers.py::test_native_worker_keeps_existing_custody_assertions_with_toolkits_installed[none]
```

The delegated, unchanged assertion is in
`tests/core/generation/test_build_commitment_worker.py`, in
`test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission`:

```python
assert evidence["value"]["view"]["job_digest"] == state["preparation"]["job_digest"]
```

The worker/controller digest is
`sha256:dac56c4cba3d152c7c5f14b7d79f86104836ec667928f714889517c0ab6cc572`;
the shared fixture's digest is
`sha256:774c8dc44da0b407493291fc138bb554c6a83cde8a31e8a3d70be7071feb330b`.
Read-only inspection of both saved states shows the same request digest,
`8b643e29b99219897f4d8cdcddf84d4f8cd14ae03f8f0a41fbf8214f122b011e`.
The shared `test_rs1_custody.py::admitted_build` calls `prepare_request`
directly without provider inputs and has zero external providers. The actual
public controller and rebuilt worker have all three installed provider IDs.
Their commitment, returned output and evidence-authority checks completed
before the comparison with the native-only fixture failed.

The exact initial integrated run
[46766380842](https://github.com/banodoco/astrid-agent/actions/runs/46766380842),
job `143068069615`, completed with **131 passed and 1 failed** on `e003998f`.
Its complete PASSED and FAILED ID sets match the local run. The same assertion
failed with hosted worker/controller digest
`sha256:98973863ff7adae5172337835baf811c0e63c01d61b553dbf59ad07e650cbd14`
and native-only fixture digest
`sha256:affc77c981e8b21326b049792627f1825ff4a6d916a274d0051e0f3792ac22a1`.
Artifact `focused-proof-46766380842-1` has ID `15550802836`.

This same test ID passed on original task head `79238336` in hosted run
[46711726119](https://github.com/banodoco/astrid-agent/actions/runs/46711726119),
job `142872727062`; its PASSED record was independently read. It is therefore
a newly failing retained test, not an inherited red or an accepted waiver.
The two mutation-refusal cases, both native graph parity cases and chained
native preset consumption still pass. No existing assertion, fixture or
production custody function was changed to obtain a pass.

[Ruling request #7328756864](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7328756864)
reports the exact failure before any repair. The initial failing commit and
run remain in history, and that exact test ID remains in the final `Proof:`
inventory.

## Lead-authorized task-local fixture follow-up

The manager escalated the bounded fixture proposal in
[#7329173456](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7329173456).
[Lead #7329186693](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7329186693)
authorizes it only with the same real installed-group admitted snapshot on
both sides, all shared digest/evidence assertions retained, and an explicit
mismatched-snapshot refusal control. Exact pre-edit reservations are in
[#7329294994](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7329294994).

The new task-local `toolkit_admitted_build` fixture reuses the honestly
generated CPU source and request, installs the two toolkit IDs through the
existing route, and calls actual `entries.build_entry`. It reloads that real
sealed build, verifies the three installed identities against the registry,
and supplies it to the unchanged core worker control. The controller and
worker independently use their existing real host factory; no provider facts,
snapshot, admission receipt or worker source state is injected. Only this
task's worker cases switch fixture binding. The native graph parity tests
retain their original fixture and assertions.

`test_native_worker_refuses_changed_provider_snapshot` admits the original
group for the controller, then removes only the story toolkit through real
`install_group` and builds a second genuine public admission from the same
source/request. Its provider snapshot contains NKD and finish and has a
different digest. The test substitutes that real second snapshot only into
the worker handoff, retaining the original controller commitment. It checks
both snapshot identities explicitly before calling production `run_job`.
A preparation guard makes any attempt to prepare the engine fail the test;
production reconstruction must instead refuse the mismatched commitment.
The refusal must leave the post-removal collection and retained NKD identity
unchanged. This is a task-local substitution control, not a proof of remote
group shipping or selected external execution.

Initial follow-up diagnostics are preserved explicitly: the first complete
worker-module run passed all six prior cases, but its new negative case only
removed the live toolkit and failed the preparation guard (6 passed / 1 failed,
227.78 seconds). That setup had not changed the frozen controller snapshot:
`prepare.py::_resolved_job` deliberately reuses the admitted snapshot in the
prepared-source handoff. The correction supplies the intended distinct,
genuinely admitted snapshot and keeps the refusal assertion/guard. A subsequent
replay hit `ENOSPC` in the workspace temporary directory while copying the
worker bundle; that was an infrastructure failure, not a custody verdict.
The unchanged selector was rerun with the same pinned environment and
temporary files under `/tmp`. That replay reached the intended production
refusal in `stages.verify_build_execution_context` before preparation:
`ValueError("H3 worker build differs from the admitted build commitment")`.
The new harness had expected the narrower CLI `JobInputError`; its exception
check was corrected to this exact existing domain refusal and full message.
No inherited assertion, source pin or production path changed.

The entire shared `test_rs1_custody.py` and
`tests/core/generation/test_build_commitment_worker.py`, including its digest
comparison, are byte-unchanged. An AST comparison also verifies every
pre-existing assertion in this task's edited worker module is unchanged.
No product custody code is edited.

## Remaining claims and recommendation

| Missing input | Claim still blocked | Existing owner / evidence |
| --- | --- | --- |
| 116-P1 C | Exact group-installed provider shipping/custody and provider-level pre-claim refusal on local/attached/RunPod paths | Protected P1 ownership; new runtime observation still returns empty worker selection |
| Selected executable fixture proof | Actual toolkit lowering through existing sockets, used-node/model reconciliation, duplicate-kind/conflict and stale/untrusted/unshipped-provider execution refusals | Typed lowering code is now present through the accepted input; these unchanged toolkit sidecars still contain no executable lowering, and no selected external execution is claimed |
| CS-3 / 67-U5 | Phased guide scheduling in the final composition | Pending Plan 68 CC-4 input |
| CS-4 / 67-U7 | Real NKD curve action and consumption of a toolkit preset at an NKD-owned point | Current exact NKD source has no action or owned point |
| CS-8 / 67-U11 and Plan 70 recipe | Programme and continuation recipe integration, final exact/soft report | Not landed in the assigned base |

Recommendation: retain this task integration and its authorized fixture
follow-up, with the old empty-host finding closed by the new evidence. The
manager/orchestrator joins the remaining
accepted exact prerequisites in the prescribed order, then resumes CS-9 for
selected external lowering/custody and real curve/preset consumption. Do not
replace P1/RS1 production functions from this task. Plan 67 R remains the one
final review round; this work commissions no review.

## Historical 16-selector focused proof

The two existing baseline controls passed on the pinned base (2 passed):

```text
tests/core/generation/test_build_commitment_worker.py::test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission[none]
tests/packs/h3_av/test_provider_snapshot_integration.py::test_provider_absence_leaves_native_graph_and_requirements_unchanged
```

First P1-B integration selectors (the historical 16-selector `Proof:` trailer):

```text
tests/packs/h3_av/test_composed_toolkits.py
tests/packs/h3_av/test_composed_toolkit_workers.py
tests/packs/h3_av/test_composed_toolkit_projection.py
tests/core/generation/test_extension_facts.py
tests/core/extensions/test_installed_provider_host.py::test_group_install_remains_metadata_only_and_discoverable
tests/core/extensions/test_installed_provider_host.py::test_group_installed_provider_reaches_public_capability_projection
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_are_exact_immutable_and_metadata_only
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_refuse_unadmitted_bytes
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_follow_current_disable
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_reach_both_factories
tests/core/test_core_sdk_pack_neutral.py
tests/packs/h3_av/test_host_provider_inputs.py
tests/packs/h3_av/test_provider_contributions.py
tests/core/pack/test_defaults.py::test_h3_nkd_default_selection_and_opt_out
tests/core/pack/test_release_manifest.py::test_h3_nkd_frozen_release_pin_group
tests/packs/h3_av/test_runtime_declaration_sync.py::test_nkd_cache_join_is_exact_and_not_a_worker_checkout
```

Run locally with `bash scripts/worker-env/agent-pytest.sh <selectors> -q -rA`.
The first module contains 13 cases and the second now contains 7, including
the authorized mismatch control. Initial original-harness
failures checked the consumer ID in the human error string instead of
`compatibility.pack_id`, and looked for the literal word `soft` in a report
that exposes conditioning/ownership fields. The final harness checks those
real structured fields, preserves full graph equality and all existing worker
assertions, and changes no pre-existing test or production behavior. The final
exact counts and hosted run are recorded in the board handoff. The six new
projection cases passed without changing an existing test assertion. The
integrated inventory retains all 104 accepted B cases and adds three CS-11
default-selection/frozen-group/cache preservation controls. The deliberately
unresolved P1-C worker-selection test is not part of B's accepted inventory;
the actual worker diagnostic above keeps that gap visible.

The initial 132-case local inventory was: original CS-9 **18 passed / 1 failed**, new
projection **6 passed**, accepted P1-B **104 passed**, and CS-11 preservation
**3 passed**. The separate initial projection-only run passed all six cases
in 68.82 seconds. Runtime/test source bytes stayed fixed throughout the final
run; this proof document was then updated to record its failure. The exact
published integration's hosted result matched it exactly, as recorded above.
The fixture follow-up's complete seven-case local run passed all six existing
cases; the new negative setup diagnostics are recorded above. After correcting
that new setup and its exact domain-error check, the final mismatch selector
passed in **52.05 seconds**, with one existing warning. The six passing cases
and their fixture code were unchanged during those new-negative-only edits.
The final commit retains the full 16-selector inventory for exact-head hosted
proof, now 133 cases. Its exact results belong in the signed board handoff.

Resume-authored paths: this document, the new projection test module, its
new diagnostic JSON, and the authorized task-local worker fixture/control.
All other incoming changes are the exact accepted merge input. Adjacent
authored production edits: none. Existing CS-11 receipts, source files,
original CS-9 test assertions and fixture pack bytes: unchanged.


## Accepted setup-only repair continuation

[Manager #7337141287](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7337141287)
authorizes the exact accepted repair source
`53e0200440192682f8447da0f526d1621b0cdc38`. The
[merged gate #7335302505](https://github.com/banodoco/astrid-dev/issues/2090#issuecomment-7335302505)
authenticates Plan 116 merge `88be003aef460859bbfc75f5309f0060ae92f6d1`
and [run 46802597060](https://github.com/banodoco/astrid-agent/actions/runs/46802597060):
674 passed and two failed distinct IDs, 684 executed occurrences, with no new
failure against its accepted source and frozen current baselines. Its two
unwaived failures are the recipe-lock inventory and P1-C worker selection;
36 integration IDs remain excluded. This gate is scoped and is not full CS-9.

The retained U13 input is `1d0aa9fe0cc6a6880ca42a67cafb02ab97de7cfd`, tree
`0139c3d5aac08608be52895148809c03bdb3b5e4`. A reporting-only checkpoint,
`1ebe32ccdd46697c181cd04d94dcb43c3a064ba4`, has that exact unchanged tree
and sole parent `1d0aa9fe`. Its expanded baseline run is
[46826414885](https://github.com/banodoco/astrid-agent/actions/runs/46826414885).
No test, source, fixture, pin or workflow changes in that checkpoint. The
repair successor is a single-parent child of this checkpoint, with exact SHA,
tree, run and results in the signed board handoff.

### Exact transfer boundary and invariants

The accepted source has ancestry `53e02004 -> 2a1eb81d -> 154c9cc2`.
The parent `154c9cc2` additionally imports selected-default-closure work, while
merge `88be003a` includes still later Plan 116 history. This continuation
therefore transfers only the complete approved delta
`154c9cc236a24c019cb03ed5c489de4371579008..53e0200440192682f8447da0f526d1621b0cdc38`:
**four test files, nine setup lines replaced**. It does not merge either
Plan 116 ancestry into U13. All four original file blobs matched the repair's
predecessor exactly before application, and all four resulting file blobs
match the accepted repair source exactly.

| File under `tests/packs/h3_av/` | Exact changed functions | Setup-only change |
| --- | --- | --- |
| `test_capabilities.py` | `test_generic_host_accepts_only_a_mapping_from_the_optional_hook` | Private replacement accepts optional `registry` |
| `test_provider_snapshot_integration.py` | `_engine`; `test_injected_provider_refusals_precede_public_graph_compilation` | Override the existing dictionary key before namespace construction; factory accepts optional `registry` |
| `test_remote_prepared_source_handoff.py` | `test_remote_provider_snapshot_roundtrip_never_reassembles_or_imports_provider`; `test_restored_controller_snapshot_refuses_different_worker_node_identity` | Three factory replacements accept optional `registry` |
| `test_socket_intents.py` | `test_describe_intent_cli_groups_native_and_fixture_without_changing_normal_description`; `test_generic_capability_hook_without_intent_keeps_its_mapping` | Same namespace override and optional factory/private-helper argument |

All **289 assertion ASTs**, **62 raises/fail call ASTs**, and **68 test
definitions/decorator lists** in these four files are unchanged. Existing
fixture files, test IDs, marks, expected values and production code are
unchanged. No additional setup repair is inferred from this authorization.
The only U13-authored documentation change is this proof record. The CS-11
receipts, exact NKD/toolkit fixture bytes, both previous diagnostic receipts,
the task-local worker fixture and original worker assertions remain exact.

### Expanded proof scope and baseline attribution

The current contiguous `Proof:` trailer is the exact accepted **41-selector**
inventory plus the existing three CS-9 modules and two additional CS-11
controls: **46 selectors**. It includes `test_socket_review_repairs.py` and
retains the source's six repeated installed-provider controls so both the
full-file and prior focused evidence remain visible. Distinct test IDs and
executed occurrences must be reported separately; parameter IDs containing
spaces must be retained in full.

```text
tests/core/extensions/test_installed_provider_host.py
tests/core/generation/test_extension_facts.py
tests/core/generation/test_h3_build_after_outputs.py
tests/core/generation/test_h3_execution_selection.py
tests/core/generation/test_h3_local_job.py
tests/core/generation/test_h3_prepared_source_worker.py
tests/core/generation/test_local_job_h3_evidence.py
tests/packs/h3_av/test_automatic_conform.py
tests/packs/h3_av/test_build_custody_context.py
tests/packs/h3_av/test_capabilities.py
tests/packs/h3_av/test_conform_display_aspect.py
tests/packs/h3_av/test_conform_timing_repair.py
tests/packs/h3_av/test_continuation_minimum_source_context.py
tests/packs/h3_av/test_generation.py
tests/packs/h3_av/test_h3_plain_inputs_video_frames_judge.py
tests/packs/h3_av/test_lead_in.py
tests/packs/h3_av/test_native_masked_edit.py
tests/packs/h3_av/test_non16x9_masked_edit_cpu.py
tests/packs/h3_av/test_plain_video_ref_conform.py
tests/packs/h3_av/test_provider_identity_drift.py
tests/packs/h3_av/test_provider_snapshot_integration.py
tests/packs/h3_av/test_remote_prepared_source_handoff.py
tests/packs/h3_av/test_runtime_declaration_sync.py
tests/packs/h3_av/test_skill_examples_admitted.py
tests/packs/h3_av/test_socket_assembly.py
tests/packs/h3_av/test_socket_intents.py
tests/packs/h3_av/test_source_rate_prepare.py
tests/packs/h3_av/test_static_regions.py
tests/core/generation/test_h3_middle_range_conform_cpu.py
tests/integrations/test_runpod_slot_path_cpu.py
tests/packs/h3_av/test_speedup_lora.py
tests/core/extensions/test_installed_provider_host.py::test_group_install_remains_metadata_only_and_discoverable
tests/core/extensions/test_installed_provider_host.py::test_group_installed_provider_reaches_public_capability_projection
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_are_exact_immutable_and_metadata_only
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_refuse_unadmitted_bytes
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_follow_current_disable
tests/core/extensions/test_installed_provider_host.py::test_group_extension_facts_reach_both_factories
tests/core/test_core_sdk_pack_neutral.py
tests/packs/h3_av/test_host_provider_inputs.py
tests/packs/h3_av/test_provider_contributions.py
tests/packs/h3_av/test_socket_review_repairs.py
tests/packs/h3_av/test_composed_toolkits.py
tests/packs/h3_av/test_composed_toolkit_workers.py
tests/packs/h3_av/test_composed_toolkit_projection.py
tests/core/pack/test_defaults.py::test_h3_nkd_default_selection_and_opt_out
tests/core/pack/test_release_manifest.py::test_h3_nkd_frozen_release_pin_group
```

All normal lane marker exclusions remain unchanged. The two entirely
integration-marked selectors (`test_h3_middle_range_conform_cpu.py` and
`test_runpod_slot_path_cpu.py`) execute no tests in this workflow; they are
**NO-RESULT**, not passing proof. Together with the generation integration
case, the accepted inventory discloses 36 gated IDs, including two GPU-marked
cases. No opt-in integration, custom-node/model installation or GPU/paid
execution is authorized or claimed.

Source baselines: accepted source `53e02004`, run
[46787356761](https://github.com/banodoco/astrid-agent/actions/runs/46787356761);
frozen current `154c9cc2`, run
[46778591489](https://github.com/banodoco/astrid-agent/actions/runs/46778591489);
and pre-B `f11402bf5950f2bf0c8f4bebde6dd3f8ed027595`, run
[46778585954](https://github.com/banodoco/astrid-agent/actions/runs/46778585954).
These source runs use VibeComfy `55c3948212d23cf037fae8a4c6faad77d33e7279`;
U13 retains `3ec908513a6c953c57d3e068c05248bc74f3e56f`. Runtime and lifecycle
pins remain those above. The same-tree U13 baseline is consequently the
primary comparison; the accepted source and merged gate add attributed
history, not a substitute for the U13 environment. Use the canonical
`env/baseline-diff.py` from astrid-dev
`eb3b334b5d40d53447b0e4fee27da10b41f25f0d` on lossless per-selector logs and
record strict exit codes, every failed ID, missing IDs and gated lanes.

The local pinned environment was restored successfully with the exact four
identities recorded above. The focused local command covers the four repaired
files through `scripts/worker-env/agent-pytest.sh`, with `-q -rA` and JUnit
reporting. Its actual outcome and the expanded exact-head hosted proof, run
IDs and remaining claims belong in the signed board handoff; no pending run
is claimed green.
P1-C ordinary worker shipping/custody, selected external lowering, the actual
NKD curve action/preset, CS-3 and later recipe inputs remain explicit blockers.
Plan 67 R remains the single final round. No plan merge, PR, force, extra
review, unrelated Plan 116 metadata/subset change, or source pin update occurs.
